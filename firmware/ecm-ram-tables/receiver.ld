/* The configuration block is at 0xDE800; the code follows it. Both are blank flash in the
 * factory program, in sector 14, which a calibration flash never erases. */
SECTIONS
{
    . = 0x000DEA00;
    .text : { *(.text .text.* .rodata .rodata.*) }
    /DISCARD/ : { *(.comment .note* .eh_frame*) }
    ASSERT(SIZEOF(.text) <= 0x1600, "the receiver does not fit in sector 14")
    .data : { *(.data .data.* .bss .bss.* COMMON) }
    ASSERT(SIZEOF(.data) == 0, "no static variables: their RAM would not be ours")
}
