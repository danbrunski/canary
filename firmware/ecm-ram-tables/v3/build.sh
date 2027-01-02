#!/usr/bin/env bash
# Build receiver version 3: ../receiver.c, unchanged, then flow.c -> receiver.bin +
# receiver.json. Needs sh-elf-gcc (Ubuntu: gcc-sh-elf). Both outputs are committed, and
# tests/test_ecm_flow_correction.py rebuilds and compares them.
#   build.sh [output directory]
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
out="${1:-$here}"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
# The same flags as ../build.sh: receiver.c has to come out byte for byte as in version 2.
sh-elf-gcc -m2 -mb -Os -mrenesas -ffreestanding -fno-builtin -fno-jump-tables -fno-tree-loop-distribute-patterns \
  -fno-common -fno-toplevel-reorder -Wall -Wextra -Werror -nostdlib -nostartfiles \
  -Wl,-T,"$here/receiver.ld" -Wl,-e,_flow_start_up -Wl,--build-id=none \
  -o "$work/receiver.elf" "$here/../receiver.c" "$here/flow.c"
sh-elf-objcopy -O binary -j .text "$work/receiver.elf" "$out/receiver.bin"
symbol() { sh-elf-nm "$work/receiver.elf" | awk -v s="_$1" '$3 == s { print "0x" toupper(substr($1, 3)) }'; }
sum() { sha256sum "$1" | cut -d' ' -f1; }
cat > "$out/receiver.json" <<JSON
{
  "base": "0x0DEA00",
  "start_up": "$(symbol flow_start_up)",
  "service": "$(symbol service)",
  "cycle": "$(symbol cycle)",
  "source_sha256": "$(sum "$here/../receiver.c")",
  "sources": {
    "../receiver.c": "$(sum "$here/../receiver.c")",
    "flow.c": "$(sum "$here/flow.c")"
  }
}
JSON
