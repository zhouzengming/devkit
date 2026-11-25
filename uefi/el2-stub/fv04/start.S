/* SPDX-License-Identifier: BSD-3-Clause */
/*
 * Minimal EL2 passthrough hypervisor stub for Qualcomm QCS8550 (KalamaP / FV04)
 *
 * Loaded by SBL1 as QHEE (sw_id = 0x15) at physical address 0x80000000 inside
 * the reserved hyp_mem carveout (0x80000000..0x81200000).
 *
 * Entered from QSEE (tz_a, EL3) in EL2h:
 *   - Primary boot (@ 0x80000000): completes QSEE SMC 0x02000a02(0x22) boot
 *     handshake, initializes clean architectural EL2 state (MMU off, GICv3 SRE,
 *     CNTVOFF_EL2 = 0, FP/SVE untrapped), and jumps to APPSBL (U-Boot uefi_a
 *     @ 0xa7000000) while remaining in EL2h so U-Boot and Linux boot natively
 *     at EL2 (VHE /dev/kvm).
 *   - Secondary warm-boot trampoline (@ 0x800000f8, matching OEM Gunyah offset):
 *     initializes per-CPU EL2 registers and branches to per-CPU target entry
 *     in EL2h if invoked as a warm-boot trampoline.
 */

#define APPSBL_DEFAULT_BASE	0xa7000000

/* SCTLR_EL2 reset value with MMU/caches disabled and architectural RES1 bits */
#define SCTLR_EL2_INIT		0x30c50830

/* HCR_EL2: RW=1 (AArch64 execution), VM=0 (Stage-2 off), no traps */
#define HCR_EL2_PASSTHROUGH	(1 << 31)

/* CPTR_EL2 (E2H=0): clear TFP (bit 10), TZ (bit 8), TTA (bit 20) -> no FP/SVE traps */
#define CPTR_EL2_NO_TRAP	0x000032ff

/* SPSR_EL2: D=1, A=1, I=1, F=1, M[4:0]=0b01001 (EL2h) */
#define SPSR_EL2_EL2H		0x000003c9

/* GICv3 ICC_SRE_EL2 system register encoding (S3_4_C12_C9_5) */
#define ICC_SRE_EL2		S3_4_C12_C9_5
/* GICv3 ICH_HCR_EL2 system register encoding (S3_4_C12_C11_0) */
#define ICH_HCR_EL2		S3_4_C12_C11_0

	.section .text.boot, "ax"
	.global _start
	.global _secondary_entry

/* ========================================================================
 * 0x80000000: Primary cold-boot entry from QSEE (EL3 -> EL2h)
 * ======================================================================== */
_start:
	msr	daifset, #0xf

	/* Put SCTLR_EL2 in known safe MMU-off state before touching memory */
	ldr	x10, =SCTLR_EL2_INIT
	msr	sctlr_el2, x10
	isb

	/* Save initial x0 passed by QSEE EL3 */
	adr	x1, saved_qsee_x0
	str	x0, [x1]

	/*
	 * Perform QSEE boot/TRNG handshake SMC 0x02000a02(0x22, buf, 0x20)
	 * matching OEM Gunyah @ 0x80000018..0x80000038 so QSEE state tracking
	 * records QHEE startup completion cleanly. Ignore non-zero return on
	 * stripped/alternative TZ builds rather than wedging in WFE.
	 */
	mov	x0, #0x0a02
	movk	x0, #0x0200, lsl #16
	mov	x1, #0x22
	adrp	x2, qsee_smc_buf
	add	x2, x2, :lo12:qsee_smc_buf
	mov	x3, #0x20
	mov	x7, xzr
	stp	xzr, xzr, [x2]
	stp	xzr, xzr, [x2, #16]
	smc	#0x0

	/* Wipe handshake buffer */
	adrp	x4, qsee_smc_buf
	add	x4, x4, :lo12:qsee_smc_buf
	stp	xzr, xzr, [x4]
	stp	xzr, xzr, [x4, #16]

	/* Configure per-CPU EL2 architectural state */
	bl	el2_cpu_init

	/* Determine APPSBL entry: always jump to U-Boot @ 0xa7000000 in EL2h */
	ldr	x19, =APPSBL_DEFAULT_BASE

	/* Clear general-purpose registers for clean U-Boot handoff */
	mov	x0, xzr
	mov	x1, xzr
	mov	x2, xzr
	mov	x3, xzr
	mov	x4, xzr

	mov	x9, #SPSR_EL2_EL2H
	msr	spsr_el2, x9
	msr	elr_el2, x19
	dsb	sy
	isb
	eret

	/* Pad to exact offset 0x0f8 to match OEM Gunyah secondary entry ABI */
	.org 0x0f8

/* ========================================================================
 * 0x800000f8: Secondary CPU warm-boot entry (MPIDR Aff1 = CPU 0..7)
 * Entered in EL2h with x0 = target entry PA (or per-CPU slot if 0).
 * ======================================================================== */
_secondary_entry:
	msr	daifset, #0xf
	mov	x19, x0

	ldr	x10, =SCTLR_EL2_INIT
	msr	sctlr_el2, x10
	isb

	bl	el2_cpu_init

	/* If x0 (x19) is non-zero, treat it directly as EL2h jump target */
	cbnz	x19, 1f

	/* Otherwise look up per-CPU mailbox entry [cpu_id] (Aff1 bits [15:8]) */
	mrs	x5, mpidr_el1
	ubfx	x6, x5, #8, #8
	cmp	x6, #8
	b.hs	2f
	adrp	x7, secondary_mbox
	add	x7, x7, :lo12:secondary_mbox
	lsl	x6, x6, #4
	add	x7, x7, x6
	ldp	x19, x0, [x7]
	cbz	x19, 2f

1:
	mov	x9, #SPSR_EL2_EL2H
	msr	spsr_el2, x9
	msr	elr_el2, x19
	dsb	sy
	isb
	eret

2:
	wfe
	b	2b

/* ========================================================================
 * Common per-CPU EL2 initialization routine
 * ======================================================================== */
el2_cpu_init:
	/* Install minimal EL2 vector table */
	adrp	x9, _el2_vectors
	add	x9, x9, :lo12:_el2_vectors
	msr	vbar_el2, x9

	/* Stage-2 disabled, AArch64 RW=1, no traps to EL2 */
	mov	x9, #HCR_EL2_PASSTHROUGH
	msr	hcr_el2, x9

	/* Allow FP/SIMD/SVE & system register access without trapping */
	ldr	x9, =CPTR_EL2_NO_TRAP
	msr	cptr_el2, x9
	msr	mdcr_el2, xzr
	msr	hstr_el2, xzr

	/* Mirror hardware MIDR / MPIDR to virtual ID registers */
	mrs	x9, midr_el1
	msr	vpidr_el2, x9
	mrs	x9, mpidr_el1
	msr	vmpidr_el2, x9

	/* Enable EL1/EL0 physical timer & counter access, zero virtual offset */
	mov	x9, #0x3
	msr	cnthctl_el2, x9
	msr	cntvoff_el2, xzr

	/* Enable GICv3 system register interface for lower ELs and clear vGIC */
	mrs	x9, ICC_SRE_EL2
	orr	x9, x9, #0xf
	msr	ICC_SRE_EL2, x9
	isb
	msr	ICH_HCR_EL2, xzr

	/* Ensure Stage-1 EL2 & Stage-2 TLBs are clean */
	msr	vttbr_el2, xzr
	tlbi	alle2
	dsb	ish
	isb
	ret

/* ========================================================================
 * Minimal EL2 exception vector table (2 KiB aligned)
 * Returns SMCCC_RET_NOT_SUPPORTED (-1) on unexpected HVC calls from EL1.
 * ======================================================================== */
	.balign 0x800
_el2_vectors:
	/* Current EL with SP0 */
	b	_vec_hang
	.balign 0x80
	b	_vec_hang
	.balign 0x80
	b	_vec_hang
	.balign 0x80
	b	_vec_hang

	/* Current EL with SPx */
	.balign 0x80
	b	_vec_hang
	.balign 0x80
	b	_vec_hang
	.balign 0x80
	b	_vec_hang
	.balign 0x80
	b	_vec_hang

	/* Lower EL using AArch64 */
	.balign 0x80
	b	_vec_lower_sync
	.balign 0x80
	b	_vec_hang
	.balign 0x80
	b	_vec_hang
	.balign 0x80
	b	_vec_hang

	/* Lower EL using AArch32 */
	.balign 0x80
	b	_vec_hang
	.balign 0x80
	b	_vec_hang
	.balign 0x80
	b	_vec_hang
	.balign 0x80
	b	_vec_hang

_vec_lower_sync:
	/* If HVC64 (EC == 0x16), return -1 (NOT_SUPPORTED); else hang safely */
	mrs	x18, esr_el2
	lsr	x18, x18, #26
	cmp	x18, #0x16
	b.ne	_vec_hang
	mov	x0, #-1
	eret

_vec_hang:
	wfe
	b	_vec_hang

/* ========================================================================
 * Data / BSS (within 0x80000000..0x80004000)
 * ======================================================================== */
	.section .data, "aw"
	.balign 64
saved_qsee_x0:
	.quad	0

	.balign 64
qsee_smc_buf:
	.fill	8, 8, 0

	.balign 64
secondary_mbox:
	/* 8 CPUs x (entry_pa, context_id) */
	.fill	16, 8, 0
