/** @file
  AidLux FV01 (QCS6490) One-Click Reboot-to-Fastboot UEFI Application.

  Reverse-engineered against FV01_V02.07 XBL (PmicDxe + ResetRuntimeDxe) & ABL (LinuxLoader.efi):
  - PmicDxe maps EFI_PM_PON_SOFT_SPARE (3) to SPMI SDAM nvram@7100 offset 0x48 (0x7148).
  - ResetRuntimeDxe writes (Reason << 1) with mask 0xFE into EFI_PM_PON_SOFT_SPARE.
  - LinuxLoader.efi jump table maps Reason == 2 (SetValue = 0x04) to Fastboot Mode (18D1:D00D).
  - Supports both EFI_QCOM_PMIC_PON_PROTOCOL (97044b58-...) and EFI_QCOM_PMIC_PWRON_PROTOCOL
    (9ba45b66-..., vtable +0x20/+0x28), then triggers PSCI SYSTEM_RESET via EfiResetCold.

  SPDX-License-Identifier: BSD-2-Clause-Patent
**/

#include <Uefi.h>
#include <Library/BaseLib.h>
#include <Library/DebugLib.h>
#include <Library/UefiApplicationEntryPoint.h>
#include <Library/UefiBootServicesTableLib.h>
#include <Library/UefiLib.h>
#include <Library/UefiRuntimeServicesTableLib.h>
#include <Protocol/EFIPmicPon.h>

#define FV01_FASTBOOT_REASON_CODE     2U
#define FV01_PON_SOFT_SPARE_FASTBOOT  ((UINT8)(FV01_FASTBOOT_REASON_CODE << 1)) /* 0x04 */
#define FV01_PON_SOFT_SPARE_MASK      0xFEU

/* Fallback EFI_QCOM_PMIC_PWRON_PROTOCOL (9ba45b66-efa4-441c-a3e4-ed2224786be2, Rev 0x1000B) */
typedef struct {
  UINT64                    Revision;
  VOID                     *GetPonPblStatus;
  VOID                     *SetPonTrigger;
  VOID                     *GetPonRtStatus;
  EFI_PM_PON_GET_SPARE_REG  GetSpareReg;      /* +0x20 */
  EFI_PM_PON_SET_SPARE_REG  SetSpareReg;      /* +0x28 */
} FV01_PMIC_PWRON_PROTOCOL;

STATIC EFI_GUID mQcomPmicPwrOnProtocolGuid = {
  0x9ba45b66, 0xefa4, 0x441c, { 0xa3, 0xe4, 0xed, 0x22, 0x24, 0x78, 0x6b, 0xe2 }
};

EFI_STATUS
EFIAPI
RebootToFastbootMain (
  IN EFI_HANDLE        ImageHandle,
  IN EFI_SYSTEM_TABLE  *SystemTable
  )
{
  EFI_STATUS                  Status;
  EFI_QCOM_PMIC_PON_PROTOCOL *PmicPon   = NULL;
  FV01_PMIC_PWRON_PROTOCOL   *PmicPwrOn = NULL;
  UINT8                       ReadBack  = 0;
  BOOLEAN                     Programmed = FALSE;

  Print (L"\r\n[FV01] Requesting Reboot to Fastboot (USB 18D1:D00D)...\r\n");

  Status = gBS->LocateProtocol (&gQcomPmicPonProtocolGuid, NULL, (VOID **)&PmicPon);
  if (!EFI_ERROR (Status) && (PmicPon != NULL) && (PmicPon->SetSpareReg != NULL)) {
    Status = PmicPon->SetSpareReg (
                        0,
                        EFI_PM_PON_SOFT_SPARE,
                        FV01_PON_SOFT_SPARE_FASTBOOT,
                        FV01_PON_SOFT_SPARE_MASK
                        );
    if (!EFI_ERROR (Status)) {
      if (PmicPon->GetSpareReg != NULL) {
        PmicPon->GetSpareReg (0, EFI_PM_PON_SOFT_SPARE, &ReadBack);
      }
      Print (
        L"[FV01] PMIC PON_SOFT_SPARE (SDAM 0x7148) set to 0x%02x (readback=0x%02x).\r\n",
        FV01_PON_SOFT_SPARE_FASTBOOT,
        ReadBack
        );
      Programmed = TRUE;
    } else {
      Print (L"[FV01] Warning: PmicPon->SetSpareReg failed: %r\r\n", Status);
    }
  }

  if (!Programmed) {
    Status = gBS->LocateProtocol (&mQcomPmicPwrOnProtocolGuid, NULL, (VOID **)&PmicPwrOn);
    if (!EFI_ERROR (Status) && (PmicPwrOn != NULL) && (PmicPwrOn->SetSpareReg != NULL)) {
      Status = PmicPwrOn->SetSpareReg (
                            0,
                            EFI_PM_PON_SOFT_SPARE,
                            FV01_PON_SOFT_SPARE_FASTBOOT,
                            FV01_PON_SOFT_SPARE_MASK
                            );
      if (!EFI_ERROR (Status)) {
        if (PmicPwrOn->GetSpareReg != NULL) {
          PmicPwrOn->GetSpareReg (0, EFI_PM_PON_SOFT_SPARE, &ReadBack);
        }
        Print (
          L"[FV01] PMIC PwrOn SOFT_SPARE (SDAM 0x7148) set to 0x%02x (readback=0x%02x).\r\n",
          FV01_PON_SOFT_SPARE_FASTBOOT,
          ReadBack
          );
        Programmed = TRUE;
      }
    }
  }

  if (!Programmed) {
    Print (
      L"[FV01] Note: PmicDxe is not active in Minimal UEFI build; performing standard Cold Reset.\r\n"
      L"       (Boot uefi-fv01-full.img or uefi-fv01-full-acpi.img for software Fastboot jump.)\r\n"
      );
    gBS->Stall (1500000);
  } else {
    Print (L"[FV01] Issuing PSCI Cold Reset into ABL Fastboot...\r\n");
    gBS->Stall (300000);
  }

  gRT->ResetSystem (EfiResetCold, EFI_SUCCESS, 0, NULL);
  CpuDeadLoop ();
  return EFI_SUCCESS;
}
