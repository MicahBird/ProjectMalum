"""Merging the IPSW's static trust caches into one module, for both packers.

One module because XNU skips external module indices of 2 and up as engineering trust caches, so an installed
system's hashes have to sit in the first."""
from __future__ import annotations

import struct
from collections.abc import Iterable

HEADER = 24  # u32 version, 16-byte uuid, u32 entry count
ENTRY_SIZE = {1: 22, 2: 24}  # cdhash[20], hash type, flags, and in version 2 constraint category and padding


def merge(modules: list[bytes], added: Iterable[bytes] = ()) -> bytes:
    """A version 2 module holding the entries of `modules` (version 1 or 2, not IM4P) and the cdhashes `added`.

    The first module to name a hash wins, and it keeps the first module's uuid."""
    by_hash: dict[bytes, bytes] = {}
    for module in modules:
        version = struct.unpack_from("<I", module, 0)[0] if len(module) >= HEADER else None
        if version not in ENTRY_SIZE:
            raise ValueError(f"not a trust cache of version 1 or 2: {module[:4].hex()}")
        size, count = ENTRY_SIZE[version], struct.unpack_from("<I", module, 20)[0]
        if len(module) != HEADER + count * size:
            raise ValueError(f"trust cache of {len(module)} bytes does not hold its {count} entries")
        for at in range(HEADER, len(module), size):
            entry = module[at : at + size]
            # Clear the constraint category (byte 22), so binaries on an unsealed system volume don't hit
            # AMFI launch constraint violations; they stay platform binaries.
            by_hash.setdefault(entry[:20], entry[:22] + b"\0\0")
    for cdhash in added:
        if len(cdhash) != 20:
            raise ValueError(f"a cdhash is 20 bytes, not {len(cdhash)}")
        by_hash[cdhash] = cdhash + bytes([2, 0, 0, 0])  # SHA-256
    uuid = modules[0][4:20]
    return struct.pack("<I16sI", 2, uuid, len(by_hash)) + b"".join(by_hash[key] for key in sorted(by_hash))
