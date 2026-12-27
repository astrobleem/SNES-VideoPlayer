#!/usr/bin/env python3
"""Write the standard checksum/complement of this 1 MiB HiROM image."""
import struct
import sys
from pathlib import Path

path = Path(sys.argv[1])
data = bytearray(path.read_bytes())
if len(data) != 0x100000 or data[0xffd5] != 0x31:
    raise SystemExit("Expected the player's 1 MiB Fast HiROM image")
# The pair always contributes 510 to the byte sum. Normalize the fields
# before computing so a repeated build/update produces the same result.
offset = 0xffdc
struct.pack_into("<HH", data, offset, 0xffff, 0)
checksum = sum(data) & 0xffff
struct.pack_into("<HH", data, offset, checksum ^ 0xffff, checksum)
assert sum(data) & 0xffff == checksum
path.write_bytes(data)
