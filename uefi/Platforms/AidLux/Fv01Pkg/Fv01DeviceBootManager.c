/** @file
  AidLux FV01 Board-Specific DeviceBootManagerLib:
  - Registers COM6 GENI UART (SerialDxe + TerminalDxe VT-UTF8 115200 8N1) into
    ConIn, ConOut, and ErrOut alongside 1080p HDMI GOP & USB Keyboard.
  - Signals gSdCardInitGuid & gUsbControllerInitGuid early so UFS, TF Card (SDC2),
    and USB3/USB2 XHCI controllers enumerate before boot option scanning.
  - Provides a 3-second dual-console hotkey banner ([ESC]/[F2] Boot Menu, [S] Shell,
    [F] Reboot to Fastboot, [Enter] Boot Now) usable from both COM6 and USB keyboard.
  - Overrides DeviceBootManagerUnableToBoot() so FV01 drops into built-in UEFI Shell
    instead of calling smartphone EfiResetShutdown (power-off) when no OS is present!

  SPDX-License-Identifier: BSD-2-Clause-Patent
**/

#include <Uefi.h>
#include <Guid/Acpi.h>
#include <Guid/Fdt.h>
#include <Guid/PcAnsi.h>
#include <Guid/SerialPortLibVendor.h>
#include <Library/BaseLib.h>
#include <Library/BaseMemoryLib.h>
#include <Library/DebugLib.h>
#include <Library/DeviceBootManagerLib.h>
#include <Library/DevicePathLib.h>
#include <Library/MemoryAllocationLib.h>
#include <Library/MsBootOptionsLib.h>
#include <Library/PcdLib.h>
#include <Library/UefiBootManagerLib.h>
#include <Library/UefiBootServicesTableLib.h>
#include <Library/UefiLib.h>
#include <Protocol/DevicePath.h>
#include <Protocol/FirmwareVolume2.h>
#include <Protocol/LoadedImage.h>

#pragma pack(1)
typedef struct {
  VENDOR_DEVICE_PATH        SerialVendor;
  UART_DEVICE_PATH          Uart;
  VENDOR_DEVICE_PATH        TerminalType;
  EFI_DEVICE_PATH_PROTOCOL  End;
} FV01_SERIAL_TERMINAL_DEVICE_PATH;
#pragma pack()

STATIC EFI_GUID mFv01ShellFileGuid = {
  0x7C04A583, 0x9E3E, 0x4F1C, { 0xAD, 0x65, 0xE0, 0x52, 0x68, 0xD0, 0xB4, 0xD1 }
};

extern EFI_GUID gFv01RebootToFastbootFileGuid;

STATIC FV01_SERIAL_TERMINAL_DEVICE_PATH mSerialTerminalDevicePath = {
  {
    {
      HARDWARE_DEVICE_PATH,
      HW_VENDOR_DP,
      {
        (UINT8)(sizeof (VENDOR_DEVICE_PATH)),
        (UINT8)((sizeof (VENDOR_DEVICE_PATH)) >> 8)
      }
    },
    EDKII_SERIAL_PORT_LIB_VENDOR_GUID
  },
  {
    {
      MESSAGING_DEVICE_PATH,
      MSG_UART_DP,
      {
        (UINT8)(sizeof (UART_DEVICE_PATH)),
        (UINT8)((sizeof (UART_DEVICE_PATH)) >> 8)
      }
    },
    0,
    115200,
    8,
    1,
    1
  },
  {
    {
      MESSAGING_DEVICE_PATH,
      MSG_VENDOR_DP,
      {
        (UINT8)(sizeof (VENDOR_DEVICE_PATH)),
        (UINT8)((sizeof (VENDOR_DEVICE_PATH)) >> 8)
      }
    },
    EFI_VT_UTF8_GUID
  },
  {
    END_DEVICE_PATH_TYPE,
    END_ENTIRE_DEVICE_PATH_SUBTYPE,
    {
      (UINT8)(sizeof (EFI_DEVICE_PATH_PROTOCOL)),
      (UINT8)((sizeof (EFI_DEVICE_PATH_PROTOCOL)) >> 8)
    }
  }
};

STATIC
VOID
EFIAPI
Fv01DummyEventNotify (
  IN EFI_EVENT  Event,
  IN VOID       *Context
  )
{
}

STATIC
VOID
Fv01SignalGuidEvent (
  IN CONST EFI_GUID  *EventGroupGuid
  )
{
  EFI_STATUS Status;
  EFI_EVENT  Event;

  Status = gBS->CreateEventEx (
                  EVT_NOTIFY_SIGNAL,
                  TPL_CALLBACK,
                  Fv01DummyEventNotify,
                  NULL,
                  EventGroupGuid,
                  &Event
                  );
  if (!EFI_ERROR (Status)) {
    gBS->SignalEvent (Event);
    gBS->CloseEvent (Event);
  }
}

STATIC
BOOLEAN
Fv01HasConfigTable (
  IN CONST EFI_GUID  *TableGuid
  )
{
  UINTN Index;

  for (Index = 0; Index < gST->NumberOfTableEntries; Index++) {
    if (CompareGuid (&gST->ConfigurationTable[Index].VendorGuid, TableGuid)) {
      return TRUE;
    }
  }

  return FALSE;
}

STATIC
EFI_STATUS
Fv01LaunchFvAppByGuid (
  IN EFI_GUID    *FileGuid,
  IN CHAR16      *Description
  )
{
  EFI_STATUS                         Status;
  EFI_LOADED_IMAGE_PROTOCOL         *LoadedImage = NULL;
  MEDIA_FW_VOL_FILEPATH_DEVICE_PATH  FileNode;
  EFI_DEVICE_PATH_PROTOCOL          *DevicePath  = NULL;
  EFI_BOOT_MANAGER_LOAD_OPTION       LoadOption;

  ZeroMem (&FileNode, sizeof (FileNode));
  ZeroMem (&LoadOption, sizeof (LoadOption));

  EfiInitializeFwVolDevicepathNode (&FileNode, FileGuid);

  Status = gBS->HandleProtocol (
                  gImageHandle,
                  &gEfiLoadedImageProtocolGuid,
                  (VOID **)&LoadedImage
                  );
  if (EFI_ERROR (Status) || (LoadedImage == NULL)) {
    return Status;
  }

  DevicePath = AppendDevicePathNode (
                 DevicePathFromHandle (LoadedImage->DeviceHandle),
                 (EFI_DEVICE_PATH_PROTOCOL *)&FileNode
                 );
  if (DevicePath == NULL) {
    return EFI_OUT_OF_RESOURCES;
  }

  Status = EfiBootManagerInitializeLoadOption (
             &LoadOption,
             LoadOptionNumberUnassigned,
             LoadOptionTypeBoot,
             LOAD_OPTION_CATEGORY_APP | LOAD_OPTION_ACTIVE,
             Description,
             DevicePath,
             NULL,
             0
             );
  FreePool (DevicePath);
  if (EFI_ERROR (Status)) {
    return Status;
  }

  EfiBootManagerBoot (&LoadOption);
  EfiBootManagerFreeLoadOption (&LoadOption);
  return EFI_SUCCESS;
}

STATIC
VOID
Fv01LaunchBootManagerMenu (
  VOID
  )
{
  EFI_STATUS                   Status;
  EFI_BOOT_MANAGER_LOAD_OPTION MenuOption;

  ZeroMem (&MenuOption, sizeof (MenuOption));
  Status = MsBootOptionsLibGetBootManagerMenu (&MenuOption, NULL);
  if (!EFI_ERROR (Status)) {
    EfiBootManagerBoot (&MenuOption);
    EfiBootManagerFreeLoadOption (&MenuOption);
  }
}

EFI_HANDLE
EFIAPI
DeviceBootManagerBeforeConsole (
  OUT EFI_DEVICE_PATH_PROTOCOL   **DevicePath,
  OUT BDS_CONSOLE_CONNECT_ENTRY  **PlatformConsoles
  )
{
  mSerialTerminalDevicePath.Uart.BaudRate = PcdGet64 (PcdUartDefaultBaudRate);
  mSerialTerminalDevicePath.Uart.DataBits = PcdGet8 (PcdUartDefaultDataBits);
  mSerialTerminalDevicePath.Uart.Parity   = PcdGet8 (PcdUartDefaultParity);
  mSerialTerminalDevicePath.Uart.StopBits = PcdGet8 (PcdUartDefaultStopBits);

  /* Register COM6 VT-UTF8 Serial Terminal into ConIn, ConOut, and ErrOut */
  EfiBootManagerUpdateConsoleVariable (
    ConIn,
    (EFI_DEVICE_PATH_PROTOCOL *)&mSerialTerminalDevicePath,
    NULL
    );
  EfiBootManagerUpdateConsoleVariable (
    ConOut,
    (EFI_DEVICE_PATH_PROTOCOL *)&mSerialTerminalDevicePath,
    NULL
    );
  EfiBootManagerUpdateConsoleVariable (
    ErrOut,
    (EFI_DEVICE_PATH_PROTOCOL *)&mSerialTerminalDevicePath,
    NULL
    );

  /* Trigger Qualcomm SDCC & USB Host controller init before console connect */
  Fv01SignalGuidEvent (&gSdCardInitGuid);
  Fv01SignalGuidEvent (&gUsbControllerInitGuid);

  return NULL;
}

EFI_DEVICE_PATH_PROTOCOL **
EFIAPI
DeviceBootManagerAfterConsole (
  VOID
  )
{
  EFI_STATUS    Status;
  EFI_INPUT_KEY Key;
  UINTN         Step;
  BOOLEAN       HasFdt;
  BOOLEAN       HasAcpi;

  /* Connect all storage (UFS, SDC2 TF card, USB Mass Storage), keyboards, and serial consoles */
  EfiBootManagerConnectAll ();
  EfiBootManagerConnectAllDefaultConsoles ();
  EfiBootManagerRefreshAllBootOption ();

  HasFdt  = Fv01HasConfigTable (&gFdtTableGuid);
  HasAcpi = Fv01HasConfigTable (&gEfiAcpi20TableGuid);

  Print (
    L"\r\n======================================================================\r\n"
    L" AidLux FV01 / A6490PF1 (QCS6490) Project Mu UEFI  [Model %d | %s]\r\n"
    L" Consoles: HDMI 1080p GOP + COM6 UART (115200 8N1 VT-UTF8)\r\n"
    L" Hotkeys : [ESC]/[F2] Boot Menu | [S] UEFI Shell | [F] Fastboot | [Enter] Boot\r\n"
    L"======================================================================\r\n",
    (INT32)FV01_DEVICE_MODEL,
    HasFdt ? L"DTB Mode (fv01-unified-v10.dtb)" : (HasAcpi ? L"ACPI 6.4 Mode" : L"Minimal Mode")
    );

  /* Drain any stale UART noise accumulated during early boot */
  if (gST->ConIn != NULL) {
    while (!EFI_ERROR (gST->ConIn->ReadKeyStroke (gST->ConIn, &Key))) {
    }
  }

  /* 3-second interactive hotkey window (60 * 50ms) */
  for (Step = 0; Step < 60; Step++) {
    if ((Step % 20) == 0) {
      Print (L"\r Auto-booting in %d second(s)... ", (INT32)(3 - (Step / 20)));
    }

    if (gST->ConIn != NULL) {
      Status = gST->ConIn->ReadKeyStroke (gST->ConIn, &Key);
      if (!EFI_ERROR (Status)) {
        if ((Key.ScanCode == SCAN_ESC) || (Key.ScanCode == SCAN_F2)) {
          Print (L"\r\n[FV01] Opening Boot Manager Menu...\r\n");
          Fv01LaunchBootManagerMenu ();
          break;
        } else if ((Key.UnicodeChar == L's') || (Key.UnicodeChar == L'S')) {
          Print (L"\r\n[FV01] Launching built-in UEFI Shell...\r\n");
          Fv01LaunchFvAppByGuid (&mFv01ShellFileGuid, L"UEFI Shell");
          break;
        } else if ((Key.UnicodeChar == L'f') || (Key.UnicodeChar == L'F')) {
          Fv01LaunchFvAppByGuid (&gFv01RebootToFastbootFileGuid, L"Reboot to Fastboot");
          break;
        } else if ((Key.UnicodeChar == CHAR_CARRIAGE_RETURN) || (Key.UnicodeChar == L'\n')) {
          Print (L"\r\n[FV01] Continuing automatic boot...\r\n");
          break;
        }
      }
    }

    gBS->Stall (50000);
  }

  Print (L"\r\n");
  return NULL;
}

EFI_DEVICE_PATH_PROTOCOL **
EFIAPI
DeviceBootManagerOnDemandConInConnect (
  VOID
  )
{
  Fv01SignalGuidEvent (&gUsbControllerInitGuid);
  return NULL;
}

VOID
EFIAPI
DeviceBootManagerProcessBootCompletion (
  OUT EFI_BOOT_MANAGER_LOAD_OPTION  *BootOption
  )
{
}

EFI_STATUS
EFIAPI
DeviceBootManagerPriorityBoot (
  IN OUT EFI_BOOT_MANAGER_LOAD_OPTION  *BootOption
  )
{
  return EFI_NOT_FOUND;
}

VOID
EFIAPI
DeviceBootManagerUnableToBoot (
  VOID
  )
{
  /*
   * Never return to SiliciumPkg BootManager.c's EfiResetShutdown!
   * Drop cleanly into built-in UEFI Shell & Boot Manager Menu so the developer
   * can inspect storage (`map -r`), ACPI tables (`acpiview`), or run `RebootToFastboot`.
   */
  while (TRUE) {
    EfiBootManagerConnectAll ();
    EfiBootManagerRefreshAllBootOption ();

    Print (
      L"\r\n[FV01 BDS] No bootable OS (\\EFI\\BOOT\\BOOTAA64.EFI) found on UFS, USB, or TF card.\r\n"
      L"           Entering built-in UEFI Shell (`acpiview`, `map -r`, `bcfg`, `reset`).\r\n"
      L"           Type `exit` in Shell to open Boot Manager Menu (including Reboot to Fastboot).\r\n\r\n"
      );

    Fv01LaunchFvAppByGuid (&mFv01ShellFileGuid, L"UEFI Shell");
    Fv01LaunchBootManagerMenu ();
  }
}

VOID
EFIAPI
DeviceBootManagerBdsEntry (
  VOID
  )
{
  /* Intentionally empty: skips smartphone RfsProtection / QcomScm EBS callbacks */
}
