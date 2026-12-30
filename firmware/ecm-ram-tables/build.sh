#!/usr/bin/env bash
# Build the ECM's RAM-table receiver: receiver.c -> receiver.bin + receiver.json.
# Needs sh-elf-gcc (Ubuntu: gcc-sh-elf). Both outputs are committed, so building CANary's
# ROM needs no cross-compiler; tests/test_ecm_receiver.py rebuilds and compares them.
#   build.sh [output directory]
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
out="${1:-$here}"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
# -mrenesas: the factory compiler's convention, in which a callee also saves MACH and MACL.
sh-elf-gcc -m2 -mb -Os -mrenesas -ffreestanding -fno-builtin -fno-jump-tables -fno-tree-loop-distribute-patterns \
  -fno-common -fno-toplevel-reorder -Wall -Wextra -Werror -nostdlib -nostartfiles \
  -Wl,-T,"$here/receiver.ld" -Wl,-e,_start_up -Wl,--build-id=none \
  -o "$work/receiver.elf" "$here/receiver.c"
sh-elf-objcopy -O binary -j .text "$work/receiver.elf" "$out/receiver.bin"
symbol() { sh-elf-nm "$work/receiver.elf" | awk -v s="_$1" '$3 == s { print "0x" toupper(substr($1, 3)) }'; }
cat > "$out/receiver.json" <<JSON
{
  "base": "0x0DEA00",
  "start_up": "$(symbol start_up)",
  "service": "$(symbol service)",
  "source_sha256": "$(sha256sum "$here/receiver.c" | cut -d' ' -f1)"
}
JSON
