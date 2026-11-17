/** @file
  Non-blocking / bounded-spin Qualcomm GENI SerialPortLib for AidLux FV01 (QCS6490).
  Uses QUPv3_1 SE5 Debug UART at 0x00994000 (physical COM6, pre-initialized to 115200 8N1
  by XBL/ABL). Supports SEC, DXE Core, ShimLoader binary DXEs, and bidirectional
  SerialDxe + TerminalDxe (VT-UTF8 interactive console, UEFI Menu, UEFI Shell, GRUB2).

  SPDX-License-Identifier: BSD-2-Clause-Patent
**/

#include <Base.h>
#include <Library/BaseLib.h>
#include <Library/IoLib.h>
#include <Library/SerialPortLib.h>

#define FV01_GENI_UART_BASE          0x00994000ULL

#define SE_GENI_STATUS               0x040U
#define GENI_FW_REVISION_RO          0x068U
#define SE_UART_TX_TRANS_LEN         0x270U
#define SE_GENI_M_CMD0               0x600U
#define SE_GENI_M_CMD_CTRL_REG       0x604U
#define SE_GENI_M_IRQ_STATUS         0x610U
#define SE_GENI_M_IRQ_CLEAR          0x618U
#define SE_GENI_S_CMD0               0x630U
#define SE_GENI_S_IRQ_STATUS         0x640U
#define SE_GENI_S_IRQ_CLEAR          0x648U
#define SE_GENI_TX_FIFOn             0x700U
#define SE_GENI_RX_FIFOn             0x780U
#define SE_GENI_RX_FIFO_STATUS       0x804U

#define M_GENI_CMD_ACTIVE            BIT0
#define S_GENI_CMD_ACTIVE            BIT12

#define FW_REV_PROTOCOL_MSK          0x0000FF00U
#define FW_REV_PROTOCOL_SHFT         8
#define GENI_SE_PROTO_UART           2U

#define UART_START_TX_CMD            (1U << 27)
#define UART_START_READ_CMD          (1U << 27)

#define M_GENI_CMD_ABORT             BIT1
#define M_GENI_CMD_CANCEL            BIT2
#define M_CMD_DONE_EN                BIT0
#define M_CMD_CANCEL_EN              BIT4
#define M_CMD_ABORT_EN               BIT5

#define RX_LAST                      BIT31
#define RX_LAST_BYTE_VALID_SHFT      28
#define RX_LAST_BYTE_VALID_MSK       (7U << 28)
#define RX_FIFO_WC_MSK               0x01FFFFFFU

#define GENI_MAX_POLL_SPINS          250000U
#define RX_RING_SIZE                 256U

STATIC UINT8  mRxRing[RX_RING_SIZE];
STATIC UINT32 mRxHead  = 0;
STATIC UINT32 mRxTail  = 0;
STATIC UINT32 mRxCount = 0;

STATIC
BOOLEAN
GeniIsUartReady (
  VOID
  )
{
  UINT32 FwRev = MmioRead32 (FV01_GENI_UART_BASE + GENI_FW_REVISION_RO);
  if ((FwRev == 0) || (FwRev == 0xFFFFFFFFU)) {
    return FALSE;
  }
  return (((FwRev & FW_REV_PROTOCOL_MSK) >> FW_REV_PROTOCOL_SHFT) == GENI_SE_PROTO_UART);
}

STATIC
BOOLEAN
GeniPollMask (
  IN UINT32  RegOffset,
  IN UINT32  Mask,
  IN UINT32  Expected
  )
{
  UINT32 Spins = GENI_MAX_POLL_SPINS;
  while (Spins-- > 0) {
    if ((MmioRead32 (FV01_GENI_UART_BASE + RegOffset) & Mask) == Expected) {
      return TRUE;
    }
    CpuPause ();
  }
  return FALSE;
}

STATIC
VOID
GeniEnsureRxActive (
  VOID
  )
{
  if ((MmioRead32 (FV01_GENI_UART_BASE + SE_GENI_STATUS) & S_GENI_CMD_ACTIVE) == 0) {
    MmioWrite32 (FV01_GENI_UART_BASE + SE_GENI_S_IRQ_CLEAR, 0xFFFFFFFFU);
    MmioWrite32 (FV01_GENI_UART_BASE + SE_GENI_S_CMD0, UART_START_READ_CMD);
  }
}

STATIC
VOID
GeniAbortMainCmd (
  VOID
  )
{
  MmioWrite32 (FV01_GENI_UART_BASE + SE_GENI_M_CMD_CTRL_REG, M_GENI_CMD_CANCEL);
  if (!GeniPollMask (SE_GENI_M_IRQ_STATUS, M_CMD_CANCEL_EN, M_CMD_CANCEL_EN)) {
    MmioWrite32 (FV01_GENI_UART_BASE + SE_GENI_M_CMD_CTRL_REG, M_GENI_CMD_ABORT);
    GeniPollMask (SE_GENI_M_IRQ_STATUS, M_CMD_ABORT_EN, M_CMD_ABORT_EN);
  }
  MmioWrite32 (FV01_GENI_UART_BASE + SE_GENI_M_IRQ_CLEAR, 0xFFFFFFFFU);
}

STATIC
VOID
GeniDrainRxFifoToRing (
  VOID
  )
{
  UINT32 RxStatus;
  UINT32 WordCnt;
  UINT32 ValidBytes;
  UINT32 Word;
  UINT32 Index;

  if (!GeniIsUartReady ()) {
    return;
  }

  GeniEnsureRxActive ();

  while (mRxCount + 4 <= RX_RING_SIZE) {
    RxStatus = MmioRead32 (FV01_GENI_UART_BASE + SE_GENI_RX_FIFO_STATUS);
    WordCnt  = RxStatus & RX_FIFO_WC_MSK;
    if (WordCnt == 0) {
      break;
    }

    ValidBytes = 4;
    if ((WordCnt == 1) && ((RxStatus & RX_LAST) != 0)) {
      ValidBytes = (RxStatus & RX_LAST_BYTE_VALID_MSK) >> RX_LAST_BYTE_VALID_SHFT;
      if (ValidBytes == 0) {
        ValidBytes = 4;
      }
    }

    Word = MmioRead32 (FV01_GENI_UART_BASE + SE_GENI_RX_FIFOn);
    for (Index = 0; Index < ValidBytes; Index++) {
      mRxRing[mRxTail] = (UINT8)(Word & 0xFFU);
      mRxTail          = (mRxTail + 1) % RX_RING_SIZE;
      mRxCount++;
      Word >>= 8;
    }
  }

  MmioWrite32 (
    FV01_GENI_UART_BASE + SE_GENI_S_IRQ_CLEAR,
    MmioRead32 (FV01_GENI_UART_BASE + SE_GENI_S_IRQ_STATUS)
    );
}

RETURN_STATUS
EFIAPI
SerialPortInitialize (
  VOID
  )
{
  if (!GeniIsUartReady ()) {
    return RETURN_SUCCESS;
  }

  GeniEnsureRxActive ();
  return RETURN_SUCCESS;
}

UINTN
EFIAPI
SerialPortWrite (
  IN UINT8  *Buffer,
  IN UINTN  NumberOfBytes
  )
{
  UINTN  Offset;
  UINTN  Chunk;
  UINTN  Idx;
  UINT32 Word;

  if ((Buffer == NULL) || (NumberOfBytes == 0)) {
    return 0;
  }

  if (!GeniIsUartReady ()) {
    return NumberOfBytes;
  }

  if ((MmioRead32 (FV01_GENI_UART_BASE + SE_GENI_STATUS) & M_GENI_CMD_ACTIVE) != 0) {
    if (!GeniPollMask (SE_GENI_M_IRQ_STATUS, M_CMD_DONE_EN, M_CMD_DONE_EN)) {
      GeniAbortMainCmd ();
    } else {
      MmioWrite32 (FV01_GENI_UART_BASE + SE_GENI_M_IRQ_CLEAR, M_CMD_DONE_EN);
    }
  }

  Offset = 0;
  while (Offset < NumberOfBytes) {
    Chunk = NumberOfBytes - Offset;
    if (Chunk > 4) {
      Chunk = 4;
    }

    Word = 0;
    for (Idx = 0; Idx < Chunk; Idx++) {
      Word |= ((UINT32)Buffer[Offset + Idx]) << (Idx * 8);
    }

    MmioWrite32 (FV01_GENI_UART_BASE + SE_GENI_M_IRQ_CLEAR, 0xFFFFFFFFU);
    MmioWrite32 (FV01_GENI_UART_BASE + SE_UART_TX_TRANS_LEN, (UINT32)Chunk);
    MmioWrite32 (FV01_GENI_UART_BASE + SE_GENI_M_CMD0, UART_START_TX_CMD);
    MmioWrite32 (FV01_GENI_UART_BASE + SE_GENI_TX_FIFOn, Word);

    if (!GeniPollMask (SE_GENI_M_IRQ_STATUS, M_CMD_DONE_EN, M_CMD_DONE_EN)) {
      GeniAbortMainCmd ();
      break;
    }

    MmioWrite32 (FV01_GENI_UART_BASE + SE_GENI_M_IRQ_CLEAR, M_CMD_DONE_EN);
    Offset += Chunk;
  }

  return NumberOfBytes;
}

UINTN
EFIAPI
SerialPortRead (
  OUT UINT8  *Buffer,
  IN  UINTN  NumberOfBytes
  )
{
  UINTN BytesRead;

  if ((Buffer == NULL) || (NumberOfBytes == 0)) {
    return 0;
  }

  BytesRead = 0;
  while (BytesRead < NumberOfBytes) {
    if (mRxCount == 0) {
      GeniDrainRxFifoToRing ();
      if (mRxCount == 0) {
        break;
      }
    }

    Buffer[BytesRead++] = mRxRing[mRxHead];
    mRxHead             = (mRxHead + 1) % RX_RING_SIZE;
    mRxCount--;
  }

  return BytesRead;
}

BOOLEAN
EFIAPI
SerialPortPoll (
  VOID
  )
{
  if (mRxCount > 0) {
    return TRUE;
  }

  GeniDrainRxFifoToRing ();
  return (mRxCount > 0);
}

RETURN_STATUS
EFIAPI
SerialPortSetControl (
  IN UINT32  Control
  )
{
  return RETURN_SUCCESS;
}

RETURN_STATUS
EFIAPI
SerialPortGetControl (
  OUT UINT32  *Control
  )
{
  if (Control == NULL) {
    return RETURN_INVALID_PARAMETER;
  }

  *Control = (SerialPortPoll () ? 0U : EFI_SERIAL_INPUT_BUFFER_EMPTY)
             | EFI_SERIAL_OUTPUT_BUFFER_EMPTY
             | EFI_SERIAL_CLEAR_TO_SEND
             | EFI_SERIAL_DATA_SET_READY
             | EFI_SERIAL_CARRIER_DETECT;
  return RETURN_SUCCESS;
}

RETURN_STATUS
EFIAPI
SerialPortSetAttributes (
  IN OUT UINT64              *BaudRate,
  IN OUT UINT32              *ReceiveFifoDepth,
  IN OUT UINT32              *Timeout,
  IN OUT EFI_PARITY_TYPE     *Parity,
  IN OUT UINT8               *DataBits,
  IN OUT EFI_STOP_BITS_TYPE  *StopBits
  )
{
  if (BaudRate != NULL && *BaudRate == 0) {
    *BaudRate = 115200;
  }
  if (ReceiveFifoDepth != NULL && *ReceiveFifoDepth == 0) {
    *ReceiveFifoDepth = 16;
  }
  if (Timeout != NULL && *Timeout == 0) {
    *Timeout = 1000000;
  }
  if (Parity != NULL && *Parity == DefaultParity) {
    *Parity = NoParity;
  }
  if (DataBits != NULL && *DataBits == 0) {
    *DataBits = 8;
  }
  if (StopBits != NULL && *StopBits == DefaultStopBits) {
    *StopBits = OneStopBit;
  }

  return RETURN_SUCCESS;
}
