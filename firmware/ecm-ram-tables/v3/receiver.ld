/* As ../receiver.ld, with a second configuration block: 0xDFC00, after the code. Everything
 * is blank flash in the factory program, in sector 14, which a calibration flash never
 * erases. */
SECTIONS
{
    . = 0x000DEA00;
    .text : { *(.text .text.* .rodata .rodata.*) }
    /DISCARD/ : { *(.comment .note* .eh_frame*) }
    ASSERT(SIZEOF(.text) <= 0x1200, "the receiver runs into the second configuration block")
    .data : { *(.data .data.* .bss .bss.* COMMON) }
    ASSERT(SIZEOF(.data) == 0, "no static variables: their RAM would not be ours")
}
