/* SPDX-License-Identifier: BSD-3-Clause */
OUTPUT_FORMAT("elf64-littleaarch64")
OUTPUT_ARCH(aarch64)
ENTRY(_start)

PHDRS
{
	text PT_LOAD FLAGS(5); /* R-X */
	data PT_LOAD FLAGS(6); /* RW- */
}

SECTIONS
{
	. = 0x80000000;

	.text : ALIGN(4096) {
		*(.text.boot)
		*(.text*)
		*(.rodata*)
	} :text

	. = ALIGN(4096);
	.data : ALIGN(4096) {
		*(.data*)
		*(.bss*)
		*(COMMON)
	} :data

	/DISCARD/ : {
		*(.comment)
		*(.note*)
		*(.eh_frame*)
	}
}
