"""Offline tests for the packed-app memory unpacker helpers."""

from __future__ import annotations

import hashlib
import struct
import sys
import unittest
import zlib
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools"))
import app_unpack as unpack  # noqa: E402


def _minimal_dex(tag: bytes) -> bytes:
    data = bytearray(0x80)
    data[:8] = b"dex\n037\x00"
    struct.pack_into("<I", data, 0x20, len(data))
    struct.pack_into("<I", data, 0x24, 0x70)
    struct.pack_into("<I", data, 0x28, 0x12345678)
    struct.pack_into("<I", data, 0x34, 0x74)
    struct.pack_into("<I", data, 0x60, 1)
    struct.pack_into("<I", data, 0x6C, 0x78)
    data[0x74:0x74 + len(tag)] = tag
    return bytes(data)


def _minimal_packed_elf() -> bytes:
    data = bytearray(0x2000)
    data[:4] = b"\x7fELF"
    data[4] = 2  # ELF64
    data[5] = 1  # little endian
    data[6] = 1
    struct.pack_into("<Q", data, 0x20, 0x40)  # e_phoff
    struct.pack_into("<Q", data, 0x28, 0x1E00)  # e_shoff
    struct.pack_into("<HH", data, 0x36, 56, 3)  # e_phentsize, e_phnum
    struct.pack_into("<HHH", data, 0x3A, 64, 3, 2)  # shentsize, shnum, shstrndx

    def phdr(index: int, p_type: int, flags: int, offset: int, vaddr: int, filesz: int, memsz: int) -> None:
        struct.pack_into(
            "<IIQQQQQQ", data, 0x40 + index * 56, p_type, flags, offset, vaddr, vaddr, filesz, memsz, 0x1000
        )

    phdr(0, 1, 5, 0, 0, 0x1000, 0x1000)
    phdr(1, 1, 6, 0x1000, 0x1000, 0x1000, 0x1000)
    phdr(2, 2, 6, 0x1100, 0x1100, 0x100, 0x100)

    # Dynamic table: HASH, STRTAB, SYMTAB, STRSZ, SYMENT, NULL.
    for index, (tag, value) in enumerate(
        [(4, 0x300), (5, 0x380), (6, 0x200), (10, 4), (11, 24), (0, 0)]
    ):
        struct.pack_into("<qQ", data, 0x1100 + index * 16, tag, value)
    struct.pack_into("<II", data, 0x300, 1, 2)  # nbucket, nchain
    data[0x380:0x384] = b"foo\0"
    # One real symbol that originally pointed at section 1 (not .text).
    struct.pack_into("<IBBHQQ", data, 0x200 + 24, 1, 0, 0, 1, 0x100, 4)

    # A deliberately fake section header table: .dynsym is only one entry long.
    shstr = b"\0.dynsym\0.shstrtab\0"
    data[0x1D00 : 0x1D00 + len(shstr)] = shstr
    struct.pack_into("<IIQQQQIIQQ", data, 0x1E00, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    struct.pack_into("<IIQQQQIIQQ", data, 0x1E00 + 64, 1, 11, 2, 0x200, 0x200, 24, 2, 1, 8, 24)
    struct.pack_into("<IIQQQQIIQQ", data, 0x1E00 + 128, 9, 3, 0, 0, 0x1D00, len(shstr), 0, 0, 1, 0)
    return bytes(data)


class AppUnpackTest(unittest.TestCase):
    def test_scan_dexes_repairs_and_deduplicates(self) -> None:
        first = _minimal_dex(b"A")
        second = _minimal_dex(b"B")
        prefix = b"junk" * 4
        buffer = prefix + first + b"pad" + first + b"gap" + second + b"dex\n037\x00"
        found = unpack.scan_dexes(buffer, 0x1000)
        self.assertEqual([(addr, size) for addr, size, _data in found], [
            (0x1000 + len(prefix), len(first)),
            (0x1000 + len(prefix) + len(first) + 3 + len(first) + 3, len(second)),
        ])
        for _address, _size, data in found:
            self.assertEqual(struct.unpack_from("<I", data, 8)[0], zlib.adler32(data[12:]) & 0xFFFFFFFF)
            self.assertEqual(data[12:32], hashlib.sha1(data[32:]).digest())

    def test_repair_elf_restores_symbol_table_and_sections(self) -> None:
        original = _minimal_packed_elf()
        elf = unpack.parse_elf64(original)
        self.assertIsNotNone(elf)
        assert elf is not None
        self.assertTrue(unpack.needs_elf_repair(elf, original))
        repaired = unpack.repair_elf(elf, original)
        fixed = unpack.parse_elf64(repaired)
        self.assertIsNotNone(fixed)
        assert fixed is not None
        self.assertFalse(unpack.needs_elf_repair(fixed, repaired))
        names = unpack._section_names(fixed, repaired)
        self.assertIn(".text", names or [])
        self.assertIn(".data", names or [])
        dynsym_off = next(
            fixed.e_shoff + index * 64
            for index, name in enumerate(names or [])
            if name == ".dynsym"
        )
        self.assertEqual(struct.unpack_from("<Q", repaired, dynsym_off + 0x20)[0], 48)
        self.assertEqual(struct.unpack_from("<H", repaired, 0x200 + 24 + 6)[0], 3)
        self.assertEqual(unpack.library_base(fixed, 0, 0x40000000), 0x40000000)
        self.assertEqual(unpack.library_base(fixed, 0x1000, 0x40001000), 0x40000000)


if __name__ == "__main__":
    unittest.main()
